const assert = require("node:assert/strict");
const { mkdtempSync, rmSync } = require("node:fs");
const { tmpdir } = require("node:os");
const { join } = require("node:path");
const { test } = require("node:test");
const {
  DesktopTabsPreference,
} = require("../build/desktop-tabs-preference.cjs");

test("tabs default off and changes apply only to the next launch", (t) => {
  const directory = mkdtempSync(join(tmpdir(), "robin-desktop-tabs-"));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const filename = join(directory, "desktop-tabs.json");

  const first = new DesktopTabsPreference(filename);
  assert.equal(first.saved, false);
  assert.equal(first.enabled, false);
  assert.throws(() => first.set("true"), /Invalid tabs preference/);
  first.set(true);
  assert.equal(first.saved, true);
  assert.equal(first.enabled, false);

  const second = new DesktopTabsPreference(filename);
  assert.equal(second.enabled, true);
  second.set(false);
  assert.equal(second.saved, false);
  assert.equal(second.enabled, true);
  assert.equal(new DesktopTabsPreference(filename).enabled, false);
});
